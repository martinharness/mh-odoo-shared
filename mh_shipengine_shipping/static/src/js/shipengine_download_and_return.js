/** @odoo-module **/

import { registry } from "@web/core/registry";

// After a ShipTime label is bought from the wizard we want two things at
// once: the label to download (or print), and the user to land back on the
// delivery (the wizard is a full breadcrumb view, so returning only the
// download action leaves them parked on the wizard). A single Odoo action
// can't do both, so this client action fires the download - or, when the
// ShipTime Label report has IoT printers, runs that report so the label prints
// straight to the label printer - then returns the "next" action (the delivery
// form) for the web client to execute.
registry.category("actions").add("mh_shipengine_download_and_return", async (env, action) => {
    const params = action.params || {};

    if (params.report_action) {
        try {
            await env.services.action.doAction(params.report_action);
        } catch (error) {
            console.error("ShipTime label print failed", error);
        }
    } else if (params.download_url) {
        const link = document.createElement("a");
        link.href = params.download_url;
        if (params.download_new_window) {
            // External label URL (no stored PDF): open in a new tab.
            link.target = "_blank";
            link.rel = "noopener";
        } else {
            // Same-origin /web/content download (Content-Disposition: attachment).
            link.setAttribute("download", "");
        }
        document.body.appendChild(link);
        link.click();
        link.remove();
    }

    // Returning an action from a function client action tells the web client to
    // execute it next; a "current" target action also closes any open dialog
    // (e.g. the shipping-service-change confirmation).
    return params.next_action || { type: "ir.actions.act_window_close" };
});
