const panel = document.querySelector("[data-model-live]");
const dialog = document.querySelector("[data-start-dialog]");

if (dialog) {
    dialog.querySelector("[data-start-cancel]").addEventListener("click", () => dialog.close());
    // The panel is replaced on refresh, so the start button is caught here.
    panel.addEventListener("click", (event) => {
        if (!event.target.closest("[data-show-start]")) return;
        const option = panel.querySelector("select[name=model]").selectedOptions[0];
        dialog.querySelector("[name=model]").value = option.value;
        dialog.querySelector("[data-start-model]").textContent = option.textContent;
        dialog.querySelector("[data-start-idle]").textContent = option.dataset.idle;
        dialog.showModal();
    });
}

const keyDialog = document.querySelector("[data-key-dialog]");
if (keyDialog) {
    keyDialog.querySelector("[data-key-cancel]").addEventListener("click", () => keyDialog.close());
    document.querySelector("[data-show-key]").addEventListener("click", () => keyDialog.showModal());
}

// The key is shown once and the config is long: both are copied rather than retyped.
for (const button of document.querySelectorAll("[data-copy]")) {
    button.addEventListener("click", async () => {
        const source = button.dataset.copy === "key" ? document.querySelector("[data-new-key]") : document.querySelector("[data-opencode]");
        const label = button.textContent;
        try {
            await navigator.clipboard.writeText(source.textContent.trim());
            button.textContent = "Скопировано";
            window.setTimeout(() => { button.textContent = label; }, 2000);
        } catch {
            button.textContent = "Не удалось скопировать: выдели текст и скопируй вручную";
        }
    });
}

if (panel) {
    let alert = Date.now();
    const refreshPanel = async () => {
        // An open dialog keeps its form; a focused control is not replaced under the user.
        if (document.visibilityState !== "hidden" && !(dialog && dialog.open) && !(keyDialog && keyDialog.open) &&
                !panel.contains(document.activeElement)) {
            try {
                const response = await fetch(panel.dataset.modelLive, { redirect: "error", cache: "no-store", signal: AbortSignal.timeout?.(8000) });
                if (response.ok) {
                    const selected = panel.querySelector("select[name=model]")?.value;
                    panel.innerHTML = await response.text();
                    const select = panel.querySelector("select[name=model]");
                    if (select && Array.from(select.options).some(option => option.value === selected)) {
                        select.value = selected;
                    }
                    alert = Date.now();
                }
            } catch {
                // Keep the last snapshot while the connection recovers.
            }
        }
        if (Date.now() - alert > 15000) {
            for (const status of panel.querySelectorAll(".machine-status")) {
                status.classList.remove("machine-status-running", "machine-status-paused");
                status.textContent = "Данные не обновляются";
            }
        }
        window.setTimeout(refreshPanel, 5000);
    };
    window.setTimeout(refreshPanel, 5000);
}
