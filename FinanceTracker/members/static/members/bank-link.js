(() => {
    "use strict";
    const root = document.getElementById("bank-link-app");
    if (!root) return;
    const button = document.getElementById("bank-link-start");
    const status = document.getElementById("bank-link-status");
    const csrf = document.querySelector("#bank-link-csrf input[name=csrfmiddlewaretoken]").value;
    const brokerage = root.dataset.kind === "brokerage";
    const institution = brokerage ? "brokerage" : "bank";
    let handler;
    let completed = false;
    let retryToken = null;

    async function post(url, data) {
        const response = await fetch(url, {
            method: "POST", credentials: "same-origin",
            headers: {"Content-Type": "application/json", "X-CSRFToken": csrf},
            body: JSON.stringify(data),
        });
        let result;
        try { result = await response.json(); }
        catch (_) { throw new Error("Your session may have expired. Reload the page and sign in again."); }
        if (!response.ok) {
            const error = new Error(result.error || "The connection could not be completed.");
            error.code = result.code;
            throw error;
        }
        return result;
    }

    async function save(publicToken) {
        status.textContent = `Saving your ${institution} connection…`;
        for (let attempt = 0; attempt < 5; attempt += 1) {
            try {
                const result = await post(root.dataset.exchangeUrl, {public_token: publicToken});
                window.location.assign(result.redirect);
                return;
            } catch (error) {
                if (error.code !== "SESSION_PENDING" || attempt === 4) throw error;
                await new Promise(resolve => setTimeout(resolve, 1200));
            }
        }
    }

    async function start(resume = false) {
        button.disabled = true;
        try {
            if (retryToken !== null) {
                await save(retryToken);
                return;
            }
            if (!window.Plaid) throw new Error("Plaid could not load. Check your connection or content blocker, then reload.");
            status.textContent = "Opening Plaid…";
            const result = await post(root.dataset.tokenUrl, {connection: root.dataset.connection || null, kind: root.dataset.kind || "bank", onboarding: root.dataset.onboarding === "1", resume});
            const options = {
                token: result.link_token,
                onSuccess: async (publicToken) => {
                    completed = true;
                    retryToken = publicToken || "";
                    try { await save(retryToken); }
                    catch (error) { status.textContent = error.message; button.textContent = "Retry saving connection"; button.disabled = false; }
                },
                onExit: (error) => {
                    if (completed) return;
                    status.textContent = error ? `Plaid could not finish linking this ${institution}. You can try again.` : "Link closed. Nothing new was imported.";
                    button.disabled = false;
                    if (handler) handler.destroy();
                },
            };
            if (resume) options.receivedRedirectUri = window.location.href;
            handler = window.Plaid.create(options);
            handler.open();
        } catch (error) {
            status.textContent = error.message;
            button.disabled = false;
        }
    }
    button.addEventListener("click", () => start(false));
    if (new URLSearchParams(window.location.search).has("oauth_state_id")) start(true);
})();
