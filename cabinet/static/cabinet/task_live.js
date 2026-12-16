const panel = document.querySelector("[data-task-live]");

if (panel) {
    let lastUpdate = Date.now();
    const refreshTaskPanel = async () => {
        if (document.visibilityState !== "hidden" && !panel.contains(document.activeElement)) {
            try {
                const response = await fetch(panel.dataset.taskLive, { redirect: "error", cache: "no-store", signal: AbortSignal.timeout?.(8000) });
                if (response.ok) {
                    const html = await response.text();
                    if (!panel.contains(document.activeElement)) {
                        const attempts = new Map(Array.from(panel.querySelectorAll("[data-task-attempt]"),
                            (item) => [item.dataset.taskAttempt, item.open]));
                        panel.innerHTML = html;
                        lastUpdate = Date.now();
                        for (const item of panel.querySelectorAll("[data-task-attempt]")) {
                            if (attempts.has(item.dataset.taskAttempt)) {
                                item.open = attempts.get(item.dataset.taskAttempt);
                            }
                        }
                    }
                }
            } catch {
                // Keep the last displayed snapshot while the connection recovers.
            }
        }
        if (Date.now() - lastUpdate > 15000) {
            for (const status of panel.querySelectorAll("[data-compute-status]")) {
                status.classList.remove("machine-status-running");
                status.textContent = "Данные не обновляются";
            }
        }
        window.setTimeout(refreshTaskPanel, 3000);
    };
    window.setTimeout(refreshTaskPanel, 3000);
}
