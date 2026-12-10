from odoo import models


class ResCompany(models.Model):
    _inherit = "res.company"

    # Grams per ShipEngine weight unit, used to convert Odoo product weights
    # (stored in pounds or kilograms, per the ``product.weight_in_lbs`` system
    # parameter) into whatever unit ShipEngine is configured to expect.
    _MH_WEIGHT_UNIT_GRAMS = {
        "pound": 453.59237,
        "kilogram": 1000.0,
        "ounce": 28.349523125,
        "gram": 1.0,
    }
    _MH_WEIGHT_UNIT_LABEL = {
        "pound": "lb",
        "kilogram": "kg",
        "ounce": "oz",
        "gram": "g",
    }
    _MH_DIMENSION_UNIT_LABEL = {
        "inch": "in",
        "centimeter": "cm",
    }

    def _mh_shipengine_odoo_weight_unit(self):
        """ShipEngine-style code ('pound' or 'kilogram') matching the unit Odoo
        stores product weights in (driven by the product.weight_in_lbs param)."""
        param = self.env["ir.config_parameter"].sudo().get_param("product.weight_in_lbs")
        return "pound" if param == "1" else "kilogram"

    def _mh_shipengine_weight_to_setting(self, value):
        """Convert a weight given in Odoo's product-weight unit into the company's
        configured ShipEngine weight unit. Returns a rounded float."""
        self.ensure_one()
        value = value or 0.0
        source = self._mh_shipengine_odoo_weight_unit()
        target = self.mh_shipengine_weight_unit or "pound"
        if source == target:
            return round(value, 3)
        grams = value * self._MH_WEIGHT_UNIT_GRAMS.get(source, 1.0)
        return round(grams / self._MH_WEIGHT_UNIT_GRAMS.get(target, 1.0), 3)

    def _mh_shipengine_weight_uom_label(self):
        self.ensure_one()
        return self._MH_WEIGHT_UNIT_LABEL.get(self.mh_shipengine_weight_unit, "")

    def _mh_shipengine_odoo_weight_uom_label(self):
        self.ensure_one()
        return self._MH_WEIGHT_UNIT_LABEL.get(self._mh_shipengine_odoo_weight_unit(), "")

    def _mh_shipengine_dimension_uom_label(self):
        self.ensure_one()
        return self._MH_DIMENSION_UNIT_LABEL.get(self.mh_shipengine_dimension_unit, "")


class DeliveryCarrier(models.Model):
    _inherit = "delivery.carrier"

    def _mh_shipengine_packages_for_order(self, order, company):
        packages = super()._mh_shipengine_packages_for_order(order, company)
        # The base method builds the FALLBACK package weight from product.weight,
        # which Odoo stores in pounds, but tags it with the ShipEngine unit
        # (e.g. kg). Convert it here so website checkout live rates use the real
        # weight. When the order already has saved wizard packages, their weights
        # are entered / estimated in the ShipEngine unit already, so they are
        # left untouched (same branch condition the base method uses).
        if order and not order.mh_shipengine_package_ids:
            for package in packages:
                weight = package.get("weight") or {}
                weight["value"] = company._mh_shipengine_weight_to_setting(
                    weight.get("value") or 0.0
                ) or 1.0
        return packages
