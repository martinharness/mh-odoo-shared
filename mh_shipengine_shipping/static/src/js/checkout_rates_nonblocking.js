/** @odoo-module **/

// Let the checkout page be used while the courier rates are still loading.
//
// Core website_sale waits for the rate of EVERY delivery method before the
// checkout interaction attaches its click handlers. Rating takes a few
// seconds, so until then clicking a delivery method (e.g. Pick up in Store)
// or "Select a location" did nothing. The selected method is still rated
// first, exactly as in core; the other methods' rates now load in the
// background and fill in their price badges as they arrive. When they are
// all in, "mh:delivery-rates-done" is fired so checkout_delivery_sort.js can
// select the cheapest rate.

import { patch } from "@web/core/utils/patch";
import { Checkout } from "@website_sale/interactions/checkout";

patch(Checkout.prototype, {
    async _prepareDeliveryMethods() {
        this.dmRadios = Array.from(document.querySelectorAll('input[name="o_delivery_radio"]'));
        if (this.dmRadios.length > 0) {
            const checkedRadio = document.querySelector('input[name="o_delivery_radio"]:checked');
            this._disableMainButton();
            if (checkedRadio) {
                await this.waitFor(this._updateDeliveryMethod(checkedRadio));
                this._enableMainButton();
                await this._showPickupLocation(checkedRadio);
            }
        }
        const pending = [];
        for (const radio of this.dmRadios.filter((radio) => !radio.checked)) {
            this._showLoadingBadge(radio);
            pending.push(
                this.waitFor(this._getDeliveryRate(radio))
                    .then((rateData) => this._updateAmountBadge(radio, rateData))
                    .catch(() => {})
            );
        }
        if (this.dmRadios.length > 0) {
            Promise.allSettled(pending).then(() => {
                document.dispatchEvent(new CustomEvent("mh:delivery-rates-done"));
            });
        }
    },
});
