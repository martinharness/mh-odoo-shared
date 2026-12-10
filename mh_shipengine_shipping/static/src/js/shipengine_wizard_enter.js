/** @odoo-module **/

// Press Enter anywhere in the ShipEngine wizard to run "Get Rates".
// Scoped to the wizard form (`.o_mh_shipengine_wizard`) and only when the
// "Get Rates" button is actually visible (no active label), so it never
// interferes with the rest of the backend. Textareas keep normal Enter.
document.addEventListener(
    "keydown",
    (ev) => {
        if (ev.key !== "Enter" || ev.defaultPrevented) {
            return;
        }
        const target = ev.target;
        if (!target || typeof target.closest !== "function") {
            return;
        }
        const tag = (target.tagName || "").toLowerCase();
        if (tag === "textarea") {
            return;
        }
        const form = target.closest(".o_mh_shipengine_wizard");
        if (!form) {
            return;
        }
        const button = form.querySelector("button.o_mh_shipengine_get_rates");
        if (!button || button.disabled || button.offsetParent === null) {
            return;
        }
        ev.preventDefault();
        ev.stopPropagation();
        button.click();
    },
    true
);
