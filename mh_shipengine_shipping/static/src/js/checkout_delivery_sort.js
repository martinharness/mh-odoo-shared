/** @odoo-module **/

// Checkout delivery methods:
// * courier rates first, cheapest on top; the methods that are not a rate
//   (Bestway, Harness Hardware package, Pick up in store, Freight Collect,
//   prepaid label) underneath, in their sequence order;
// * once every rate is in (checkout_rates_nonblocking.js fires
//   "mh:delivery-rates-done"), the cheapest rate is selected - or Bestway
//   when no courier returned a rate - unless the customer already picked a
//   method themselves in this browser session.

(function () {
    "use strict";

    const USER_CHOICE_KEY = "mh_delivery_user_choice";

    let sortScheduled = false;
    let quoteLaterCarriers = null;
    let quoteLaterLoading = false;
    let selectPending = false;
    let autoSelecting = false;

    function parsePrice(text) {
        if (!text) {
            return 999999999;
        }

        if (/\bfree\b/i.test(text)) {
            return 0;
        }

        const matches = text.replace(/\s+/g, " ").match(/-?\d+(?:[.,]\d+)?\s*\$/g);
        if (!matches || !matches.length) {
            return 999999999;
        }

        const raw = matches[matches.length - 1].replace("$", "").replace(",", ".").trim();
        const value = parseFloat(raw);
        return Number.isFinite(value) ? value : 999999999;
    }

    function userChose() {
        try {
            return window.sessionStorage.getItem(USER_CHOICE_KEY) === "1";
        } catch {
            return false;
        }
    }

    function rememberUserChoice() {
        try {
            window.sessionStorage.setItem(USER_CHOICE_KEY, "1");
        } catch {
            // Storage blocked: the choice is simply not remembered.
        }
    }

    function loadQuoteLaterCarriers() {
        if (quoteLaterCarriers || quoteLaterLoading) {
            return;
        }

        quoteLaterLoading = true;
        fetch("/mh_shipengine/quote_later_carriers", {credentials: "same-origin"})
            .then((response) => response.ok ? response.json() : {})
            .then((data) => {
                quoteLaterCarriers = data || {};
                scheduleSort();
                if (selectPending) {
                    selectBestMethod();
                }
            })
            .catch(() => {
                quoteLaterCarriers = {};
            })
            .finally(() => {
                quoteLaterLoading = false;
            });
    }

    function bottomIds() {
        return (quoteLaterCarriers && quoteLaterCarriers._bottom) || [];
    }

    function findDeliveryContainer() {
        const headings = Array.from(document.querySelectorAll("h1, h2, h3, h4, legend, .h1, .h2, .h3, .h4"));
        const heading = headings.find((el) => /delivery method|shipping/i.test(el.textContent || ""));
        if (!heading) {
            return null;
        }

        let current = heading;
        for (let i = 0; i < 8 && current; i++) {
            const radios = current.querySelectorAll('input[type="radio"]');
            if (radios.length >= 2) {
                return current;
            }
            current = current.parentElement;
        }

        return null;
    }

    function radioRow(input) {
        return (
            input.closest(".list-group-item") ||
            input.closest("label") ||
            input.closest(".form-check") ||
            input.closest(".o_delivery_carrier_select") ||
            input.parentElement
        );
    }

    function radioCarrierId(input) {
        const candidates = [
            input.value,
            input.dataset.carrierId,
            input.dataset.deliveryCarrierId,
            input.id,
        ];

        for (const value of candidates) {
            const match = String(value || "").match(/\d+/);
            if (match) {
                return match[0];
            }
        }

        return "";
    }

    function isNoRateRow(row) {
        const text = (row.textContent || "").replace(/\s+/g, " ").trim().toLowerCase();

        if (!text) {
            return false;
        }

        const noRatePhrases = [
            "returned no website rate",
            "no website rate",
            "no rates",
            "no rate",
            "rate unavailable",
            "not available",
            "could not calculate",
            "cannot calculate",
            "unable to calculate",
            "shipengine returned http",
            "shipengine returned invalid",
            "shipengine is not configured",
            "address is incomplete",
            "no shippable package",
            "not enabled for website checkout",
        ];

        return noRatePhrases.some((phrase) => text.includes(phrase));
    }

    function replaceFreeText(row, label) {
        if (!row || !label) {
            return;
        }

        const walker = document.createTreeWalker(row, NodeFilter.SHOW_TEXT);
        let node = walker.nextNode();
        while (node) {
            if ((node.nodeValue || "").trim().toLowerCase() === "free") {
                node.nodeValue = node.nodeValue.replace(/free/i, label);
                return;
            }
            node = walker.nextNode();
        }

        const exactElement = Array.from(row.querySelectorAll("*"))
            .reverse()
            .find((element) => (element.textContent || "").trim().toLowerCase() === "free");
        if (exactElement) {
            exactElement.textContent = label;
        }
    }

    function collectRows(container) {
        const radios = Array.from(container.querySelectorAll('input[type="radio"]'));
        const rows = [];
        const bottom = bottomIds();

        for (const radio of radios) {
            const row = radioRow(radio);
            if (!row || rows.some((item) => item.row === row)) {
                continue;
            }

            const carrierId = radioCarrierId(radio);
            const bottomIndex = bottom.indexOf(carrierId);
            rows.push({
                row: row,
                radio: radio,
                carrierId: carrierId,
                parent: row.parentElement,
                price: parsePrice(row.textContent || ""),
                name: (row.textContent || "").trim().toLowerCase(),
                hidden: row.style.display === "none",
                bottomIndex: bottomIndex,
                isRate: bottomIndex === -1,
            });
        }

        return rows;
    }

    function hideNoRateRows(rows) {
        let selectedHidden = false;

        for (const item of rows) {
            const hidden = isNoRateRow(item.row);
            item.row.style.display = hidden ? "none" : "";
            item.hidden = hidden;

            if (hidden && item.radio && item.radio.checked) {
                item.radio.checked = false;
                selectedHidden = true;
            }
        }

        return selectedHidden;
    }

    function applyQuoteLaterLabels(rows) {
        if (!quoteLaterCarriers) {
            return;
        }

        for (const item of rows) {
            const label = quoteLaterCarriers[item.carrierId];
            if (!label || typeof label !== "string") {
                continue;
            }
            replaceFreeText(item.row, label);
        }
    }

    function applyDeliveryGridBorder(visibleRows) {
        for (const item of visibleRows) {
            item.row.style.borderTop = "";
        }

        const firstVisible = visibleRows[0];
        if (firstVisible) {
            firstVisible.row.style.borderTop = "1px solid var(--bs-border-color, #dee2e6)";
        }
    }

    function compareRows(a, b) {
        // Courier rates first, cheapest on top.
        if (a.isRate !== b.isRate) {
            return a.isRate ? -1 : 1;
        }
        if (a.isRate) {
            if (a.price !== b.price) {
                return a.price - b.price;
            }
            return a.name.localeCompare(b.name);
        }
        // Then the non-rate methods in their sequence order.
        return a.bottomIndex - b.bottomIndex;
    }

    function cheapestRate(rows) {
        return rows
            .filter((item) => item.isRate && !item.hidden && item.radio && !item.radio.disabled && item.price < 999999999)
            .sort(compareRows)[0];
    }

    function selectRow(item) {
        if (item && item.radio && !item.radio.checked) {
            // click() fires a trusted "change" in Chrome: not the customer's choice.
            autoSelecting = true;
            try {
                item.radio.click();
            } finally {
                autoSelecting = false;
            }
        }
    }

    function selectBestMethod() {
        if (userChose()) {
            selectPending = false;
            return;
        }
        if (!quoteLaterCarriers) {
            // Wait for the method list; loadQuoteLaterCarriers() comes back here.
            selectPending = true;
            loadQuoteLaterCarriers();
            return;
        }
        selectPending = false;

        const container = findDeliveryContainer();
        if (!container) {
            return;
        }
        const rows = collectRows(container);
        const best = cheapestRate(rows);
        if (best) {
            selectRow(best);
            return;
        }
        const fallbackId = quoteLaterCarriers._default;
        selectRow(rows.find((item) => item.carrierId === fallbackId && !item.hidden));
    }

    function sortDeliveryMethods() {
        loadQuoteLaterCarriers();

        const container = findDeliveryContainer();
        if (!container) {
            return;
        }

        const rows = collectRows(container);
        if (rows.length < 2) {
            return;
        }

        applyQuoteLaterLabels(rows);
        const selectedHidden = hideNoRateRows(rows);

        const visibleRows = rows.filter((item) => !item.hidden);
        const sortedRows = [...visibleRows].sort(compareRows);

        if (selectedHidden) {
            // The selected method lost its rate: take the cheapest rate, else Bestway.
            const fallbackId = quoteLaterCarriers && quoteLaterCarriers._default;
            selectRow(cheapestRate(rows) || sortedRows.find((item) => item.carrierId === fallbackId) || sortedRows[0]);
        }

        if (visibleRows.length < 2) {
            applyDeliveryGridBorder(visibleRows);
            return;
        }

        const parent = visibleRows[0].parent;
        if (!parent || visibleRows.some((item) => item.parent !== parent)) {
            applyDeliveryGridBorder(visibleRows);
            return;
        }

        applyDeliveryGridBorder(sortedRows);

        const alreadySorted = sortedRows.every((item, index) => item.row === visibleRows[index].row);
        if (alreadySorted) {
            return;
        }

        for (const item of sortedRows) {
            parent.appendChild(item.row);
        }
    }

    function scheduleSort() {
        if (sortScheduled) {
            return;
        }
        sortScheduled = true;

        window.requestAnimationFrame(() => {
            sortScheduled = false;
            sortDeliveryMethods();
        });
    }

    // A method the customer picks themselves is kept (for this browser session).
    document.addEventListener("change", (event) => {
        const target = event.target;
        if (event.isTrusted && !autoSelecting && target && target.name === "o_delivery_radio") {
            rememberUserChoice();
        }
    }, true);

    document.addEventListener("mh:delivery-rates-done", () => {
        // Let the last price badges render before comparing them.
        window.requestAnimationFrame(() => window.requestAnimationFrame(selectBestMethod));
    });

    document.addEventListener("DOMContentLoaded", scheduleSort);

    const observer = new MutationObserver(scheduleSort);
    observer.observe(document.documentElement, {
        childList: true,
        subtree: true,
        characterData: true,
    });
})();
