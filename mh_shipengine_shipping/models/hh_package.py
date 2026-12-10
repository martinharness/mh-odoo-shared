from odoo import _, fields, models
from odoo.exceptions import ValidationError


HH_ACCOUNT_TAG_NAME = "Account at HH"
HH_PACKAGE_PRODUCT_CODE = "SFH"


class SaleOrder(models.Model):
    _inherit = "sale.order"

    mh_include_hh_package = fields.Selection(
        [
            ("yes", "Yes"),
            ("no", "No"),
        ],
        string="Include Package from Harness Hardware",
        copy=False,
        help=(
            "Checkout choice shown to customers tagged Account at HH. "
            "Selecting Yes adds product SFH to the order."
        ),
    )
    mh_hh_package_choice_auto = fields.Boolean(
        string="Harness Hardware Package Choice Was Automatic",
        copy=False,
        help=(
            "Technical flag used to clear the automatic Yes default if the customer "
            "changes away from the Harness Hardware delivery method before answering."
        ),
    )

    def write(self, vals):
        vals = dict(vals)
        choice_is_being_saved = "mh_include_hh_package" in vals

        if choice_is_being_saved and not self.env.context.get("mh_hh_package_auto_default"):
            # A value posted by the checkout form is an explicit customer choice.
            vals["mh_hh_package_choice_auto"] = False

        result = super().write(vals)

        if choice_is_being_saved and not self.env.context.get("mh_skip_hh_package_sync"):
            self._mh_sync_hh_package_line()

        return result

    def _mh_hh_account_tag(self):
        return self.env["res.partner.category"].sudo().search(
            [("name", "=ilike", HH_ACCOUNT_TAG_NAME)],
            limit=1,
        )

    def _mh_hh_partner_tags(self):
        self.ensure_one()
        partner = self.partner_shipping_id or self.partner_id
        return self.env["delivery.carrier"].sudo()._mh_partner_tags_for_delivery(partner)

    def _mh_hh_package_is_eligible(self):
        self.ensure_one()
        account_tag = self._mh_hh_account_tag()
        return bool(account_tag and account_tag in self._mh_hh_partner_tags())

    def _mh_hh_delivery_method_selected(self):
        self.ensure_one()
        account_tag = self._mh_hh_account_tag()
        return bool(
            account_tag
            and self.carrier_id
            and account_tag in self.carrier_id.sudo().mh_allowed_partner_category_ids
        )

    def _mh_prepare_hh_package_checkout(self):
        """Apply or clear only the automatic checkout default.

        An explicit Yes/No answer is preserved when the customer moves back and forth
        through checkout. An automatically selected Yes is cleared when the customer
        changes away from the HH-only delivery method.
        """
        for order in self:
            if order.state not in ("draft", "sent"):
                continue

            eligible = order._mh_hh_package_is_eligible()
            hh_delivery_selected = eligible and order._mh_hh_delivery_method_selected()

            if not eligible:
                if (
                    order.mh_include_hh_package
                    or order.mh_hh_package_choice_auto
                    or order.order_line.filtered("mh_hh_package_line")
                ):
                    order.with_context(
                        mh_hh_package_auto_default=True,
                        mh_skip_hh_package_sync=True,
                    ).write({
                        "mh_include_hh_package": False,
                        "mh_hh_package_choice_auto": False,
                    })
                    order._mh_sync_hh_package_line()
                continue

            if hh_delivery_selected and not order.mh_include_hh_package:
                order.with_context(
                    mh_hh_package_auto_default=True,
                    mh_skip_hh_package_sync=True,
                ).write({
                    "mh_include_hh_package": "yes",
                    "mh_hh_package_choice_auto": True,
                })
            elif not hh_delivery_selected and order.mh_hh_package_choice_auto:
                order.with_context(
                    mh_hh_package_auto_default=True,
                    mh_skip_hh_package_sync=True,
                ).write({
                    "mh_include_hh_package": False,
                    "mh_hh_package_choice_auto": False,
                })
                order._mh_sync_hh_package_line()

    def _mh_hh_package_product(self):
        self.ensure_one()
        return self.env["product.product"].sudo().with_company(self.company_id).search(
            [
                ("default_code", "=", HH_PACKAGE_PRODUCT_CODE),
                ("active", "=", True),
                "|",
                ("company_id", "=", False),
                ("company_id", "=", self.company_id.id),
            ],
            limit=1,
        )

    def _mh_hh_package_bottom_sequence(self):
        self.ensure_one()
        package_lines = self.order_line.filtered("mh_hh_package_line")

        if hasattr(self, "_mh_shipengine_shipping_order_lines"):
            shipping_lines = self._mh_shipengine_shipping_order_lines()
        else:
            shipping_lines = self.order_line.filtered(
                lambda line: "is_delivery" in line._fields and line.is_delivery
            )

        regular_lines = self.order_line - package_lines - shipping_lines
        return max(regular_lines.mapped("sequence") or [0]) + 1

    def _mh_refresh_hh_package_cart(self):
        self.ensure_one()

        # Preserve the existing module rule that delivery/shipping remains last.
        if hasattr(self, "_mh_shipengine_move_shipping_lines_to_bottom"):
            self._mh_shipengine_move_shipping_lines_to_bottom()

        # Re-rate delivery and refresh the website cart quantity after a line change.
        if hasattr(self, "_verify_cart_after_update"):
            self._verify_cart_after_update()

    def _mh_sync_hh_package_line(self):
        """Keep exactly one marked SFH line when the eligible customer selects Yes."""
        SaleOrderLine = self.env["sale.order.line"].sudo()

        for order in self.sudo():
            changed = False
            package_lines = order.order_line.filtered("mh_hh_package_line")
            should_include = (
                order.state in ("draft", "sent")
                and order._mh_hh_package_is_eligible()
                and order.mh_include_hh_package == "yes"
            )

            if not should_include:
                if package_lines:
                    package_lines.unlink()
                    order._mh_refresh_hh_package_cart()
                continue

            product = order._mh_hh_package_product()
            if not product:
                raise ValidationError(_(
                    "Product SFH could not be found. Please contact Martin Harness before "
                    "continuing checkout."
                ))

            matching_lines = package_lines.filtered(lambda line: line.product_id == product)
            line = matching_lines[:1]
            extra_lines = package_lines - line
            if extra_lines:
                extra_lines.unlink()
                changed = True

            target_sequence = order._mh_hh_package_bottom_sequence()

            if not line:
                values = order._prepare_order_line_values(
                    product.id,
                    1.0,
                    product.uom_id.id,
                )
                values.update({
                    "mh_hh_package_line": True,
                    "sequence": target_sequence,
                })
                line = SaleOrderLine.create(values)
                if hasattr(line, "_check_validity"):
                    line._check_validity()
                changed = True
            else:
                line_values = {}
                if line.product_uom_qty != 1.0:
                    line_values["product_uom_qty"] = 1.0
                if line.sequence != target_sequence:
                    line_values["sequence"] = target_sequence
                if line_values:
                    line.write(line_values)
                    changed = True

            if changed:
                order._mh_refresh_hh_package_cart()


class SaleOrderLine(models.Model):
    _inherit = "sale.order.line"

    mh_hh_package_line = fields.Boolean(
        string="Harness Hardware Package Line",
        copy=False,
        index=True,
        help="Technical marker for the SFH line created by the website checkout choice.",
    )
