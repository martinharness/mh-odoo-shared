"""Schedule Pickup on the MH Shipping screen (Loomis, Purolator, UPS labels).

The label card shows "Schedule Pickup" for a Loomis, Purolator or UPS label
without a booked pickup. The dialog is filled from the label: the pickup
address is the label's ship-from (the customer's address on an inbound /
swapped label, otherwise ours), with the parcels and weight. Loomis also
offers its next pickup days and same-day cut-off for the postal code.

Bookings: Loomis on the Loomis Shipments record (models/loomis_pickup.py),
Purolator and UPS as Courier Pickups (models/courier_pickup.py). The label
card then shows the pickup with a "Cancel Pickup" button, and voiding the
label cancels its pickup too.
"""

from datetime import timedelta

from odoo import _, api, fields, models
from odoo.exceptions import UserError

from ..models.courier_pickup import PURO_LOCATIONS
from ..models.loomis_pickup import pickup_window

COURIERS = [("loomis", "Loomis"), ("purolator", "Purolator"), ("ups", "UPS")]
_PREFIXES = (("LOOMIS-", "loomis"), ("PURO-", "purolator"), ("UPS-", "ups"))


def _label(picking):
    """(courier, label ref, courier's own id) of a delivery's label, or ('', '', '')."""
    ship_id = str(picking.mh_shipengine_shipment_id or picking.mh_shipengine_label_id or "") if picking else ""
    for prefix, courier in _PREFIXES:
        if ship_id.startswith(prefix):
            return courier, ship_id, ship_id[len(prefix):]
    return "", "", ""


def _loomis_record(picking):
    """The mh.loomis.shipment behind a delivery's label, or an empty recordset."""
    Shipment = picking.env["mh.loomis.shipment"].sudo()
    courier, _ref, own = _label(picking)
    if courier != "loomis":
        return Shipment
    return Shipment.search([("shipment_id", "=", own)], limit=1)


def _booked_pickup(picking):
    """The booked pickup of a delivery's label: an mh.loomis.shipment with
    pickup_state 'booked', an mh.courier.pickup, or False."""
    courier, ref, _own = _label(picking)
    if courier == "loomis":
        record = _loomis_record(picking)
        return record if record and record.pickup_state == "booked" else False
    if courier:
        return picking.env["mh.courier.pickup"].sudo().search(
            [("label_ref", "=", ref), ("state", "=", "booked")], limit=1) or False
    return False


def _cancel_booked(picking):
    """Cancel the label's booked pickup; returns its number or ''."""
    booked = _booked_pickup(picking)
    if not booked:
        return ""
    if booked._name == "mh.loomis.shipment":
        booked.company_id._mh_loomis_cancel_pickup(booked.pickup_number)
        booked.pickup_state = "cancelled"
        return booked.pickup_number
    booked._mh_cancel()
    return booked.number


class MhShipEngineWizardPickup(models.TransientModel):
    _inherit = "mh.shipengine.wizard"

    mh_pickup_can = fields.Boolean(compute="_compute_mh_pickup")
    mh_pickup_booked = fields.Boolean(compute="_compute_mh_pickup")
    mh_pickup_note = fields.Char(compute="_compute_mh_pickup", string="Pickup")
    # Names from 19.0.5.3.0 (Loomis only), kept so the upgrade can validate
    # the screen while the old stored view still names them.
    mh_loomis_can_pickup = fields.Boolean(compute="_compute_mh_pickup")
    mh_loomis_pickup_booked = fields.Boolean(compute="_compute_mh_pickup")
    mh_loomis_pickup_note = fields.Char(compute="_compute_mh_pickup")

    @api.depends("picking_id", "label_id")
    def _compute_mh_pickup(self):
        for wizard in self:
            picking = wizard.picking_id
            courier = _label(picking)[0] if picking and wizard.label_id else ""
            booked = _booked_pickup(picking) if courier else False
            can = False
            if courier and not booked:
                company = picking.company_id
                if courier == "loomis":
                    record = _loomis_record(picking)
                    can = bool(record and record.state != "voided")
                elif courier == "purolator":
                    can = company._mh_puro_direct_active()
                else:
                    can = company._mh_ups_direct_active()
            note = booked._mh_pickup_summary() if booked else ""
            wizard.mh_pickup_booked = wizard.mh_loomis_pickup_booked = bool(booked)
            wizard.mh_pickup_can = wizard.mh_loomis_can_pickup = can
            wizard.mh_pickup_note = wizard.mh_loomis_pickup_note = note

    def _mh_pickup_packages(self):
        """(parcels, total pounds) from the screen's packages, or (1, 0)."""
        packages = self.package_line_ids
        if not packages:
            return 1, 0.0
        company = self.picking_id.company_id
        unit = company.mh_shipengine_weight_unit or "pound"
        grams = company._MH_WEIGHT_UNIT_GRAMS.get(unit, 453.59237)
        pounds = sum(packages.mapped("weight")) * grams / 453.59237
        return len(packages), round(pounds, 1)

    def action_mh_schedule_pickup(self):
        self.ensure_one()
        picking = self.picking_id
        courier, ref, own = _label(picking)
        if not courier:
            raise UserError(_("Schedule Pickup works on a Loomis, Purolator or UPS label."))
        Pickup = self.env["mh.loomis.pickup.wizard"]
        if courier == "loomis":
            record = _loomis_record(picking)
            if not record:
                raise UserError(_("This Loomis label is not on the Loomis Shipments list."))
            values = Pickup._mh_label_values(record, picking)
            values["shipment_rec_id"] = record.id
        else:
            values = Pickup._mh_other_values(self, courier, own)
        values.update({"shipping_wizard_id": self.id, "courier": courier, "label_ref": ref})
        pickup = Pickup.create(values)
        return {
            "type": "ir.actions.act_window",
            "name": _("Schedule %s Pickup") % dict(COURIERS)[courier],
            "res_model": "mh.loomis.pickup.wizard",
            "view_mode": "form",
            "res_id": pickup.id,
            "target": "new",
        }

    def action_mh_cancel_pickup(self):
        self.ensure_one()
        number = _cancel_booked(self.picking_id)
        if number:
            self.picking_id.message_post(body=_("Pickup #%s cancelled.") % number)
        return self._reopen()

    def action_mh_loomis_schedule_pickup(self):
        return self.action_mh_schedule_pickup()

    def action_mh_loomis_cancel_pickup(self):
        return self.action_mh_cancel_pickup()


class MhLoomisPickupWizard(models.TransientModel):
    _name = "mh.loomis.pickup.wizard"
    _description = "Schedule Courier Pickup"

    shipping_wizard_id = fields.Many2one("mh.shipengine.wizard", ondelete="cascade")
    courier = fields.Selection(COURIERS, default="loomis", required=True)
    label_ref = fields.Char()
    shipment_rec_id = fields.Many2one("mh.loomis.shipment", string="Loomis Shipment", ondelete="cascade")
    tracking = fields.Char(string="Tracking")

    pickup_name = fields.Char(string="Name", required=True)
    pickup_attention = fields.Char(string="Attention")
    pickup_address_line_1 = fields.Char(string="Street", required=True)
    pickup_address_line_2 = fields.Char(string="Street 2")
    pickup_city = fields.Char(string="City", required=True)
    pickup_province = fields.Char(string="Province", required=True, default="ON")
    pickup_postal_code = fields.Char(string="Postal Code", required=True)
    pickup_phone = fields.Char(string="Phone", required=True)
    pickup_email = fields.Char(string="Confirmation Email", required=True,
                               help="The courier emails the pickup confirmation here.")
    residential = fields.Boolean(string="Residential Address")
    puro_location = fields.Selection(PURO_LOCATIONS, string="Pickup Spot", default="FrontDoor")
    ground = fields.Boolean()
    alternate = fields.Boolean()
    service_code = fields.Char()
    destination = fields.Char()

    pickup_date = fields.Date(string="Pickup Date", required=True)
    ready_time = fields.Float(string="Ready From", default=9.0)
    closing_time = fields.Float(string="Closes At", default=17.0)
    number_of_parcels = fields.Integer(string="Parcels", default=1)
    weight = fields.Float(string="Total Weight (lb)", default=1.0)
    pickup_location = fields.Char(string="Where to Find It", help="For the driver, e.g. front porch, side door.")
    comments = fields.Char(string="Driver Note")
    available_days = fields.Char(string="Pickup Days", readonly=True)
    cutoff_note = fields.Char(readonly=True)
    fee_note = fields.Char(readonly=True)

    @api.model
    def _mh_label_values(self, record, picking):
        """Loomis: default dialog values from the label (record: mh.loomis.shipment)."""
        company = record.company_id
        details = record._mh_label_details()
        if not details.get("pickup_postal_code") and picking:
            # Fallback: the delivery's address on an inbound label, else ours.
            partner = picking.partner_id if picking.mh_shipengine_label_swapped else company.partner_id
            details.update({
                "pickup_name": partner.commercial_partner_id.name or partner.name,
                "pickup_address_line_1": partner.street, "pickup_address_line_2": partner.street2,
                "pickup_city": partner.city, "pickup_province": partner.state_id.code,
                "pickup_postal_code": partner.zip, "pickup_phone": partner.phone,
            })
        line2 = " ".join(p for p in (details.get("pickup_address_line_2"), details.get("pickup_address_line_3")) if p)
        values = {
            "pickup_name": details.get("pickup_name") or "",
            "pickup_address_line_1": details.get("pickup_address_line_1") or "",
            "pickup_address_line_2": line2,
            "pickup_city": details.get("pickup_city") or "",
            "pickup_province": details.get("pickup_province") or "ON",
            "pickup_postal_code": details.get("pickup_postal_code") or "",
            "pickup_phone": details.get("pickup_phone") or "",
            "pickup_email": company.email or "",
            "number_of_parcels": details.get("number_of_parcels") or 1,
            "weight": details.get("weight") or 1.0,
            "tracking": record.tracking_pins or record.shipment_id,
            "comments": _("Loomis %s") % (record.tracking_pins or record.shipment_id),
        }
        today = company._mh_loomis_local_now().date()
        earliest = max(today, record.shipping_date or today)
        days = []
        try:
            days = company._mh_loomis_pickup_days(values["pickup_postal_code"], from_day=today, days=10)
        except UserError as exc:
            values["available_days"] = _("Could not ask Loomis: %s") % exc
        if days:
            values["available_days"] = ", ".join(d.strftime("%a %b %d") for d in days[:6])
            later = [d for d in days if d >= earliest]
            values["pickup_date"] = (later or days)[0]
        else:
            values["pickup_date"] = earliest
        cutoff = company._mh_loomis_cutoff_time(values["pickup_postal_code"]) if values["pickup_postal_code"] else ""
        if cutoff and len(cutoff) >= 3:
            cutoff = cutoff.zfill(4)
            values["cutoff_note"] = _("Same-day bookings for this postal code close at %s:%s.") % (cutoff[:2], cutoff[2:4])
        return values

    @api.model
    def _mh_other_values(self, shipping_wizard, courier, own):
        """Purolator / UPS: default dialog values from the delivery and label."""
        picking = shipping_wizard.picking_id
        company = picking.company_id
        swapped = bool(picking.mh_shipengine_label_swapped)
        partner = picking.partner_id if swapped else company.partner_id
        address = company._mh_shiptime_address(partner)
        parcels, pounds = shipping_wizard._mh_pickup_packages()
        if not pounds:
            pounds = round(picking.shipping_weight or picking.weight or 1.0, 1)
        tracking = picking.mh_shipengine_tracking_number or own
        values = {
            "pickup_name": address.get("companyName") or partner.name or "",
            "pickup_attention": address.get("attention") if address.get("attention") != address.get("companyName") else "",
            "pickup_address_line_1": address.get("streetAddress") or "",
            "pickup_address_line_2": address.get("streetAddress2") or "",
            "pickup_city": address.get("city") or "",
            "pickup_province": address.get("state") or "ON",
            "pickup_postal_code": address.get("postalCode") or "",
            "pickup_phone": address.get("phone") or company.partner_id.phone or "",
            "pickup_email": company.email or "",
            "residential": swapped and not partner.commercial_partner_id.is_company,
            "alternate": swapped,
            "number_of_parcels": parcels,
            "weight": pounds or 1.0,
            "tracking": tracking,
            "comments": _("%(c)s %(t)s") % {"c": dict(COURIERS)[courier], "t": tracking},
        }
        if courier == "ups":
            record = self.env["mh.ups.shipment"].sudo().search([("shipment_id", "=", own)], limit=1)
            values["service_code"] = record.service_code or "11"
            values["destination"] = record.destination_country or "CA"
            if record.tracking_numbers:
                values["tracking"] = record.tracking_numbers
            values["fee_note"] = _("UPS charges an on-call pickup fee to the UPS account.")
        if courier == "purolator":
            values["ground"] = "ground" in (picking.mh_shipengine_service_name or "").lower()
            values["puro_location"] = "FrontDoor" if swapped else "Shipping"
        now = company._mh_loomis_local_now()
        day = now.date() + timedelta(days=1) if now.hour >= 12 else now.date()
        while day.weekday() >= 5:
            day += timedelta(days=1)
        values["pickup_date"] = day
        return values

    def _mh_values(self):
        self.ensure_one()
        return {
            "name": self.pickup_name, "attention": self.pickup_attention,
            "street": self.pickup_address_line_1, "street2": self.pickup_address_line_2,
            "city": self.pickup_city, "province": self.pickup_province, "postal": self.pickup_postal_code,
            "phone": self.pickup_phone, "email": self.pickup_email,
            "residential": self.residential, "alternate": self.alternate,
            "puro_location": self.puro_location, "ground": self.ground,
            "date": self.pickup_date, "ready": self.ready_time, "until": self.closing_time,
            "pieces": self.number_of_parcels, "weight": self.weight,
            "location": self.pickup_location, "comments": self.comments,
            "service_code": self.service_code, "destination": self.destination,
            "tracking": [t.strip() for t in (self.tracking or "").split(",") if t.strip()],
            "overweight": self.number_of_parcels and (self.weight / max(self.number_of_parcels, 1)) > 70,
            "reference": self.label_ref,
        }

    def action_book(self):
        self.ensure_one()
        if self.closing_time <= self.ready_time:
            raise UserError(_("The closing time must be after the ready time."))
        wizard = self.shipping_wizard_id
        picking = wizard.picking_id if wizard else False
        if picking and _booked_pickup(picking):
            raise UserError(_("This label already has a booked pickup."))
        where = ", ".join(p for p in (self.pickup_name, self.pickup_address_line_1, self.pickup_city) if p)
        window = pickup_window(self.ready_time, self.closing_time)
        note = ""
        if self.courier == "loomis":
            record = self.shipment_rec_id
            if not record:
                raise UserError(_("This Loomis label is not on the Loomis Shipments list."))
            number = record.company_id._mh_loomis_schedule_pickup({
                "pickup_name": self.pickup_name,
                "pickup_attention": self.pickup_attention,
                "pickup_address_line_1": self.pickup_address_line_1,
                "pickup_address_line_2": self.pickup_address_line_2,
                "pickup_city": self.pickup_city,
                "pickup_province": self.pickup_province,
                "pickup_postal_code": self.pickup_postal_code,
                "pickup_phone": self.pickup_phone,
                "pickup_email": self.pickup_email,
                "pickup_date": self.pickup_date,
                "ready_time": self.ready_time,
                "closing_time": self.closing_time,
                "number_of_parcels": self.number_of_parcels,
                "weight": self.weight,
                "pickup_location": self.pickup_location,
                "comments": self.comments,
            })
            record.write({
                "pickup_number": number,
                "pickup_date": self.pickup_date,
                "pickup_window": window,
                "pickup_where": where,
                "pickup_state": "booked",
            })
        else:
            if not picking:
                raise UserError(_("Open the delivery to book its pickup."))
            company = picking.company_id
            if self.courier == "purolator":
                number, note = company._mh_puro_schedule_pickup(self._mh_values())
                environment = company.sudo().mh_puro_environment
            else:
                number, note = company._mh_ups_schedule_pickup(self._mh_values())
                environment = company.sudo().mh_ups_environment
            self.env["mh.courier.pickup"].sudo().create({
                "company_id": company.id,
                "picking_id": picking.id,
                "courier": self.courier,
                "label_ref": self.label_ref,
                "environment": environment,
                "number": number,
                "pickup_date": self.pickup_date,
                "pickup_window": window,
                "pickup_where": where,
                "note": note,
            })
        if picking:
            picking.message_post(body=_("%(c)s pickup #%(n)s booked for %(d)s %(w)s at %(a)s.%(note)s") % {
                "c": dict(COURIERS)[self.courier], "n": number, "d": self.pickup_date, "w": window,
                "a": where, "note": (" " + note + ".") if note else ""})
        if wizard:
            return wizard._reopen()
        return {"type": "ir.actions.act_window_close"}


class StockPickingCourierPickup(models.Model):
    _inherit = "stock.picking"

    def action_mh_shipengine_void_label(self):
        """Voiding a label also cancels its booked pickup."""
        for picking in self:
            booked = _booked_pickup(picking)
            if not booked:
                continue
            try:
                number = _cancel_booked(picking)
                picking.message_post(body=_("Pickup #%s cancelled with the label.") % number)
            except UserError as exc:
                picking.message_post(body=_("The pickup could not be cancelled: %s") % exc)
        return super().action_mh_shipengine_void_label()
