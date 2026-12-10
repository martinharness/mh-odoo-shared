/** @odoo-module **/

// When every courier came back without a rate, checkout_delivery_sort.js hides
// those rows and the customer is left with only "We Determine and Charge the
// Bestway" / "Pick up in store" - with nothing saying why. Say it, and point at
// the option that still works. The note disappears again as soon as a courier
// price shows (e.g. after the customer changes the address).

(function () {
    "use strict";

    const NOTICE_ID = "mh_no_courier_rates_notice";
    let scheduled = false;

    function rowOf(radio) {
        return radio.closest(".list-group-item") || radio.closest("label") || radio.parentElement;
    }

    function hasPrice(row) {
        const text = (row.textContent || "").replace(/\s+/g, " ");
        const matches = text.match(/(\d+(?:[.,]\d+)?)\s*\$/g) || [];
        return matches.some((m) => parseFloat(m.replace("$", "").replace(",", ".")) > 0);
    }

    function isLoading(row) {
        return Boolean(row.querySelector(".fa-spin, .spinner-border, .spinner-grow"));
    }

    function check() {
        const radios = Array.from(document.querySelectorAll('input[name="o_delivery_radio"]'));
        const existing = document.getElementById(NOTICE_ID);
        const rows = radios.map(rowOf).filter(Boolean);
        const hidden = rows.filter((row) => row.style.display === "none");
        const visible = rows.filter((row) => row.style.display !== "none");
        const show = hidden.length > 0 && !visible.some(isLoading) && !visible.some(hasPrice);

        if (!show) {
            if (existing) {
                existing.remove();
            }
            return;
        }
        if (existing || !visible.length) {
            return;
        }
        const notice = document.createElement("div");
        notice.id = NOTICE_ID;
        notice.className = "alert alert-warning small mb-2";
        notice.setAttribute("role", "status");
        notice.textContent =
            "Live courier rates are not loading right now. Choose “We Determine and " +
            "Charge the Bestway” and we will email you a quote with the shipping cost, " +
            "or try again in a few minutes.";
        const list = visible[0].parentElement;
        if (list && list.parentElement) {
            list.parentElement.insertBefore(notice, list);
        }
    }

    function schedule() {
        if (scheduled) {
            return;
        }
        scheduled = true;
        window.requestAnimationFrame(() => {
            scheduled = false;
            check();
        });
    }

    document.addEventListener("DOMContentLoaded", schedule);
    new MutationObserver(schedule).observe(document.documentElement, {
        childList: true,
        subtree: true,
        characterData: true,
        attributes: true,
        attributeFilter: ["style"],
    });
})();
