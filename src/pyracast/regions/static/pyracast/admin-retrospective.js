"use strict";

(() => {
    const document = window.document;
    const form = document.querySelector("[data-retrospective-form]");
    const languageNext = document.querySelector("[data-console-language-next]");
    const confirm = document.querySelector("[data-console-confirm]");

    const recordAddress = (url) => {
        window.history.replaceState(window.history.state, "", url);
        const next = url.pathname + url.search;
        languageNext.value = next;
        if (confirm) {
            const confirmation = new window.URL(confirm.href);
            confirmation.searchParams.set("next", next);
            confirm.href = confirmation.href;
        }
    };

    if (form) {
        const whole = form.querySelector("[data-retrospective-whole-period]");
        const button = form.querySelector('button[type="submit"]');

        const saveSelection = () => {
            const url = new window.URL(window.location.href);
            const period = new window.URL(whole.href);
            const fields = new window.FormData(form);
            for (const name of ["first_day", "last_day"]) {
                url.searchParams.set(name, fields.get(name));
            }
            url.searchParams.delete("times");
            period.searchParams.delete("times");
            for (const time of fields.getAll("times")) {
                url.searchParams.append("times", time);
                period.searchParams.append("times", time);
            }
            recordAddress(url);
            whole.href = period.href;
        };

        form.addEventListener("change", saveSelection);
        form.addEventListener("submit", () => {
            saveSelection();
            button.disabled = true;
        });
        window.addEventListener("pageshow", () => {
            button.disabled = false;
        });
    }

    let fragment = document.querySelector("[data-retrospective-progress]");
    if (fragment?.dataset.state !== "open") return;

    const announcement = document.querySelector("[data-retrospective-announcement]");
    const error = document.querySelector("[data-retrospective-refresh-error]");
    const reload = error.querySelector("[data-retrospective-reload]");
    const summary = (root) =>
        root.querySelector("[data-progress-summary]").textContent.trim();

    const showError = () => {
        announcement.textContent = error.dataset.announcement;
        reload.href = window.location.href;
        error.hidden = false;
    };

    const keepRequestInAddress = () => {
        const progress = new window.URL(fragment.dataset.progressUrl, window.location.href);
        const url = new window.URL(window.location.href);
        url.searchParams.set("request", progress.searchParams.get("request"));
        if (url.searchParams.has("page")) {
            url.searchParams.set("page", progress.searchParams.get("page"));
        }
        recordAddress(url);
    };

    const refresh = async () => {
        try {
            const response = await window.fetch(fragment.dataset.progressUrl);
            if (response.status !== 200 || response.redirected) {
                showError();
                return;
            }
            const page = new window.DOMParser().parseFromString(await response.text(), "text/html");
            const next = page.querySelector("[data-retrospective-progress]");
            if (!next || !["open", "finished"].includes(next.dataset.state)) {
                showError();
                return;
            }

            const previousSummary = summary(fragment);
            const nextSummary = summary(next);
            const active = document.activeElement;
            const focused = fragment.contains(active) ? active.closest("a")?.href : null;
            fragment.replaceWith(next);
            fragment = next;
            if (focused) {
                Array.from(fragment.querySelectorAll("a"))
                    .find((link) => link.href === focused)
                    ?.focus({ preventScroll: true });
            }
            if (previousSummary !== nextSummary) {
                announcement.textContent = nextSummary;
            }

            if (fragment.dataset.state === "finished") {
                window.location.reload();
                return;
            }
            setTimeout(refresh, 10000);
        } catch {
            showError();
        }
    };

    keepRequestInAddress();
    setTimeout(refresh, 10000);
})();
