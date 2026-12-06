(function () {
    const { document, PublicKeyCredential, navigator } = window;

    function supported() {
        return (
            window.isSecureContext &&
            typeof PublicKeyCredential !== "undefined" &&
            typeof PublicKeyCredential.parseCreationOptionsFromJSON ===
                "function" &&
            typeof PublicKeyCredential.parseRequestOptionsFromJSON ===
                "function" &&
            typeof PublicKeyCredential.prototype.toJSON === "function"
        );
    }

    async function request(
        form,
        url,
        body,
        redirect = "error",
        back = form.dataset.passkeyReturn,
    ) {
        const options = { redirect, cache: "no-store" };
        if (body) {
            options.method = "POST";
            options.headers = {
                Accept: "application/json",
                "Content-Type": "application/json",
                "X-CSRFToken": form.elements.namedItem("csrfmiddlewaretoken")
                    .value,
            };
            options.body = JSON.stringify(body);
        }
        try {
            return await window.fetch(url, options);
        } catch (error) {
            // A reload could send the refused POST again; read the page instead.
            window.location.assign(back);
            throw error;
        }
    }

    async function data(response) {
        if (!response.ok) throw new Error();
        return response.json();
    }

    async function assertKey(options) {
        const publicKey = PublicKeyCredential.parseRequestOptionsFromJSON(
            options.publicKey,
        );
        const credential = await navigator.credentials.get({ publicKey });
        return credential.toJSON();
    }

    async function confirm(form) {
        const url = form.dataset.passkeyConfirm;
        const options = await data(await request(form, url));
        const credential = await assertKey(options.data.request_options);
        const response = await request(form, url, { credential });
        if (!response.ok) throw new Error();
        form.submit();
    }

    function show(form, feedback, message) {
        feedback.textContent = form.querySelector(
            "[data-passkey-" + message + "]",
        ).textContent;
        feedback.hidden = false;
    }

    const failures = new Map([
        ["NotAllowedError", "dismissed"],
        ["InvalidStateError", "existing"],
    ]);

    for (const form of document.querySelectorAll("form[data-passkey-action]")) {
        const feedback = form.querySelector("[data-passkey-feedback]");
        const enrolling = form.dataset.passkeyAction === "enroll";
        let busy = false;
        let spent = false;
        let verification;
        if (!supported()) show(form, feedback, "unsupported");
        form.addEventListener("submit", async (event) => {
            if (
                window.performance.now() < Number(form.dataset.passkeyFreshFor)
            ) {
                return;
            }
            event.preventDefault();
            if (busy) return;
            const button = event.submitter;
            feedback.hidden = true;
            if (!supported()) {
                show(form, feedback, "unsupported");
                button.focus();
                return;
            }
            if (spent) {
                window.location.assign(form.dataset.passkeyReturn);
                return;
            }
            busy = button.disabled = true;
            let focus = button;
            try {
                if (!enrolling) {
                    await confirm(form);
                } else if (verification) {
                    const credential = await assertKey(verification);
                    spent = true;
                    // A lost answer can hide an added passkey; the list shows whether it was.
                    const response = await request(
                        form,
                        form.dataset.passkeyVerify,
                        { credential },
                        "manual",
                        form.dataset.passkeyDone,
                    );
                    if (response.type !== "opaqueredirect") throw new Error();
                    window.location.assign(form.dataset.passkeyDone);
                } else {
                    const options = JSON.parse(form.dataset.passkeyOptions);
                    const publicKey =
                        PublicKeyCredential.parseCreationOptionsFromJSON(
                            options.publicKey,
                        );
                    const key = await navigator.credentials.create({
                        publicKey,
                    });
                    const name = form.elements.namedItem("name").value;
                    spent = true;
                    const staged = await data(
                        await request(form, form.action, {
                            name,
                            credential: key.toJSON(),
                        }),
                    );
                    verification = staged.options;
                    spent = false;
                    for (const field of form.querySelectorAll(
                        "[data-passkey-name], [data-passkey-bridge], [data-passkey-create]",
                    )) {
                        field.hidden = true;
                    }
                    form.querySelector("[data-passkey-finish]").hidden = false;
                    focus = form.querySelector("[data-passkey-use]");
                    focus.hidden = false;
                }
            } catch (error) {
                show(form, feedback, failures.get(error.name) ?? "refused");
            } finally {
                busy = button.disabled = false;
                focus.focus();
            }
        });
    }
})();
