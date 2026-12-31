function setup(container) {
    const config = container.dataset;
    const get = name => container.querySelector(`[data-athm-${name}]`);
    const modal = get("modal");
    const phone = get("phone-input");
    const submit = get("submit");
    const steps = container.querySelectorAll("[data-athm-step]");
    let payment, timer, pollRequest;
    let busy = false, submitted = false;

    function show(step) {
        for (const element of steps) element.hidden = element.dataset.athmStep !== step;
        if (step === "phone") phone.focus();
    }

    function fail(message = config.athmUnknown) {
        get("error-text").textContent = message;
        show("error");
        get("retry").hidden = message === config.athmUnknown;
        get("close").focus();
    }

    async function post(url, body) {
        const response = await fetch(url, {
            method: "POST",
            mode: "same-origin",
            headers: {"Content-Type": "application/json", "X-CSRFToken": config.athmCsrfToken},
            body: JSON.stringify(body),
        });
        if (!response.ok) throw new Error(`ATH Móvil returned HTTP ${response.status}`);
        return response.json();
    }

    function success(reference) {
        get("reference").textContent = reference;
        show("success");
        if (config.athmSuccessUrl) {
            const url = new URL(config.athmSuccessUrl, window.location.href);
            url.searchParams.set("reference_number", reference);
            url.searchParams.set("ecommerce_id", payment.ecommerce_id);
            timer = setTimeout(() => location.assign(url), 2000);
        } else {
            timer = setTimeout(() => modal.close(), 5000);
        }
    }

    async function poll(remaining) {
        if (!remaining) return fail();
        const url = new URL(config.athmStatusUrl, window.location.href);
        url.searchParams.set("ecommerce_id", payment.ecommerce_id);
        const request = new AbortController();
        pollRequest = request;
        let data;
        try {
            const response = await fetch(url, {mode: "same-origin", signal: request.signal});
            if (response.ok) data = await response.json();
        } catch {
            // Retry transient network errors on the next poll.
        }
        if (request.signal.aborted) return;
        switch (data?.status) {
            case "COMPLETED": return success(data.reference_number);
            case "CANCEL": return fail(config.athmErrorCancelled);
            case "EXPIRED": return fail(config.athmErrorExpired);
            case "CONFIRM":
                if (submitted) break;
                submitted = true;
                busy = true;
                show("authorizing");
                try {
                    const result = await post(config.athmAuthorizeUrl, payment);
                    if (result.status === "COMPLETED") return success(result.reference_number);
                } catch {
                    // A lost response can still mean a completed charge.
                } finally {
                    busy = false;
                }
        }
        timer = setTimeout(() => poll(remaining - 1), Number(config.athmPollInterval));
    }

    async function start() {
        if (busy || submit.disabled) return;
        busy = true;
        get("button").disabled = true;
        phone.disabled = submit.disabled = true;
        get("submit-text").hidden = true;
        get("submit-loading").hidden = false;
        try {
            const result = await post(config.athmInitiateUrl, {
                checkout: config.athmCheckout,
                phone_number: phone.value.replace(/\D/g, ""),
            });
            payment = {ecommerce_id: result.ecommerce_id};
            show("waiting");
            timer = setTimeout(() => poll(Number(config.athmMaxPollAttempts)), Number(config.athmPollInterval));
        } catch {
            fail();
        } finally {
            busy = false;
            phone.disabled = submit.disabled = false;
            get("submit-text").hidden = false;
            get("submit-loading").hidden = true;
        }
    }

    async function close(confirmCancel) {
        if (busy) return;
        if (!container.querySelector('[data-athm-step="waiting"]').hidden) {
            if (confirmCancel && !confirm(config.athmConfirmCancel)) return;
            busy = true;
            clearTimeout(timer);
            pollRequest?.abort();
            try {
                await post(config.athmCancelUrl, payment);
                return fail(config.athmErrorCancelled);
            } catch {
                fail();
                return;
            } finally {
                busy = false;
            }
        }
        modal.close();
    }

    get("button").onclick = () => {
        phone.value = "";
        submit.disabled = true;
        modal.showModal();
        show("phone");
    };
    modal.oncancel = event => {
        event.preventDefault();
        close(true);
    };
    modal.onclose = () => clearTimeout(timer);
    get("close").onclick = () => close(true);
    get("cancel").onclick = () => close(false);
    get("retry").onclick = () => {
        if (config.athmFailureUrl) location.assign(config.athmFailureUrl);
        else location.reload();
    };
    phone.oninput = () => { submit.disabled = phone.value.replace(/\D/g, "").length !== 10; };
    phone.onkeydown = event => {
        if (event.key === "Enter") {
            event.preventDefault();
            start();
        }
    };
    submit.onclick = start;
}

window.initializeATHMButtons = () => {
    for (const container of document.querySelectorAll("[data-athm-container]")) {
        if (container.dataset.athmReady) continue;
        setup(container);
        container.dataset.athmReady = "true";
    }
};
window.initializeATHMButtons();
